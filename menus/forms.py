from django import forms
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.password_validation import validate_password
from django.utils.text import slugify
from .models import (
    DashboardThemeSelection,
    MenuCategory,
    MenuItem,
    PublicMenuThemeSelection,
    Restaurant,
    WhatsAppConfig,
)
from .prism_themes import resolve_prism_preset

User = get_user_model()


class SignupForm(forms.Form):
    full_name = forms.CharField(max_length=150, label='Full Name')
    email = forms.EmailField(label='Email Address')
    username = forms.CharField(max_length=150)
    password = forms.CharField(widget=forms.PasswordInput)
    confirm_password = forms.CharField(
        label='Confirm Password',
        widget=forms.PasswordInput,
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.update({'class': 'auth-input'})
        self.fields['email'].widget.attrs.update({
            'autocomplete': 'email',
            'placeholder': 'you@restaurant.com',
        })
        self.fields['username'].widget.attrs.update({
            'autocomplete': 'username',
            'placeholder': 'Choose a username',
        })
        self.fields['password'].widget.attrs['autocomplete'] = 'new-password'
        self.fields['confirm_password'].widget.attrs['autocomplete'] = 'new-password'

    def clean_full_name(self):
        full_name = ' '.join(self.cleaned_data['full_name'].split())
        if not full_name:
            raise forms.ValidationError('Enter your full name.')
        return full_name

    def clean_email(self):
        email = self.cleaned_data['email'].strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError('An account with this email already exists.')
        return email

    def clean_username(self):
        username = self.cleaned_data['username'].strip()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError('This username is already in use.')
        return username

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get('password')
        if password:
            try:
                validate_password(password)
            except forms.ValidationError as error:
                self.add_error('password', error)
        if (
            password
            and cleaned_data.get('confirm_password')
            and password != cleaned_data['confirm_password']
        ):
            self.add_error('confirm_password', 'Passwords do not match.')
        return cleaned_data


class LoginForm(forms.Form):
    identifier = forms.CharField(label='Username or Email')
    password = forms.CharField(widget=forms.PasswordInput)
    remember_me = forms.BooleanField(required=False, label='Remember me')

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        self.user_cache = None
        super().__init__(*args, **kwargs)
        self.fields['identifier'].widget.attrs.update({
            'class': 'auth-input',
            'autocomplete': 'username',
            'placeholder': 'Username or email',
        })
        self.fields['password'].widget.attrs.update({
            'class': 'auth-input',
            'autocomplete': 'current-password',
            'placeholder': 'Your password',
        })

    def clean(self):
        cleaned_data = super().clean()
        identifier = cleaned_data.get('identifier', '').strip()
        password = cleaned_data.get('password')
        if not identifier or not password:
            return cleaned_data

        username = identifier
        if '@' in identifier:
            user = User.objects.filter(email__iexact=identifier).first()
            username = user.username if user else identifier
        self.user_cache = authenticate(
            self.request,
            username=username,
            password=password,
        )
        if self.user_cache is None:
            raise forms.ValidationError('Invalid username/email or password.')
        if not self.user_cache.is_active:
            raise forms.ValidationError('This account is inactive.')
        cleaned_data['user'] = self.user_cache
        return cleaned_data

    def get_user(self):
        return self.user_cache


class RestaurantForm(forms.ModelForm):
    class Meta:
        model = Restaurant
        fields = [
            'name',
            'slug',
            'logo',
            'cover_banner',
            'description',
            'contact_number',
            'address',
            'opening_hours',
            'instagram_url',
            'facebook_url',
            'twitter_url',
            'website_url',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['slug'].required = False
        self.fields['slug'].help_text = (
            'Used in the public QR menu URL (/menu/your-restaurant/). Leave blank to auto-generate.'
        )

    def clean_slug(self):
        slug = self.cleaned_data.get('slug')
        name = self.cleaned_data.get('name', '')
        if not slug:
            slug = slugify(name) or 'restaurant'
        else:
            slug = slugify(slug)
        qs = Restaurant.objects.filter(slug=slug)
        if self.instance and self.instance.pk:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise forms.ValidationError('A restaurant with this URL slug already exists.')
        return slug


class MenuCategoryForm(forms.ModelForm):
    class Meta:
        model = MenuCategory
        fields = ['name', 'image', 'display_order', 'is_active']

    def __init__(self, *args, restaurant=None, **kwargs):
        self.restaurant = restaurant
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        if self.restaurant:
            qs = MenuCategory.objects.filter(restaurant=self.restaurant, name__iexact=name)
            if self.instance and self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise forms.ValidationError('This category already exists for this restaurant.')
        return name


class MenuItemForm(forms.ModelForm):
    class Meta:
        model = MenuItem
        fields = [
            'category',
            'image',
            'name',
            'description',
            'regular_price',
            'discount_price',
            'is_veg',
            'is_spicy',
            'is_popular',
            'availability_status',
            'display_order',
        ]
        widgets = {
            'description': forms.Textarea(attrs={'rows': 3}),
            'regular_price': forms.NumberInput(attrs={'min': '0', 'step': '0.01'}),
            'discount_price': forms.NumberInput(attrs={'min': '0', 'step': '0.01'}),
        }

    def __init__(self, *args, restaurant=None, **kwargs):
        super().__init__(*args, **kwargs)
        if restaurant is not None:
            self.fields['category'].queryset = MenuCategory.objects.filter(restaurant=restaurant)

    def clean(self):
        cleaned_data = super().clean()
        regular_price = cleaned_data.get('regular_price')
        discount_price = cleaned_data.get('discount_price')
        if regular_price is not None and regular_price < 0:
            self.add_error('regular_price', 'Regular price cannot be negative.')
        if discount_price is not None:
            if discount_price < 0:
                self.add_error('discount_price', 'Discount price cannot be negative.')
            elif regular_price is not None and discount_price >= regular_price:
                self.add_error(
                    'discount_price',
                    'Discount price must be lower than the regular price.',
                )
        return cleaned_data


class PublicMenuThemeForm(forms.ModelForm):
    class Meta:
        model = PublicMenuThemeSelection
        fields = ['theme']
        widgets = {
            'theme': forms.RadioSelect(),
        }


class DashboardThemeForm(forms.ModelForm):
    color_type = forms.ChoiceField(
        choices=DashboardThemeSelection.COLOR_TYPE_CHOICES,
        required=False,
        widget=forms.HiddenInput(),
    )

    class Meta:
        model = DashboardThemeSelection
        fields = ['theme', 'color_type']
        widgets = {
            'theme': forms.RadioSelect(),
        }

    def clean(self):
        cleaned_data = super().clean()
        theme = cleaned_data.get('theme')
        color_type = cleaned_data.get('color_type')
        if theme:
            resolved = resolve_prism_preset(theme, color_type or None)
            cleaned_data['theme'] = resolved['theme']
            cleaned_data['color_type'] = resolved['color_type']
        return cleaned_data


class WhatsAppConfigForm(forms.ModelForm):
    access_token = forms.CharField(
        required=False,
        widget=forms.PasswordInput(
            attrs={
                'placeholder': 'Leave blank to keep existing token',
                'autocomplete': 'new-password',
            },
            render_value=False,
        ),
        label='Permanent / System Access Token',
    )

    class Meta:
        model = WhatsAppConfig
        fields = [
            'is_enabled',
            'phone_number_id',
            'waba_id',
            'access_token',
            'verify_token',
            'api_version',
            'welcome_message',
        ]
        widgets = {
            'phone_number_id': forms.TextInput(
                attrs={'placeholder': 'Dedicated or shared Meta Phone Number ID'}
            ),
            'waba_id': forms.TextInput(attrs={'placeholder': 'e.g. 987654321012345'}),
            'verify_token': forms.TextInput(attrs={'placeholder': 'Enter a unique verification token'}),
            'api_version': forms.TextInput(attrs={'placeholder': 'v25.0'}),
            'welcome_message': forms.Textarea(
                attrs={
                    'rows': 3,
                    'placeholder': 'Optional custom welcome message when customers send Hi or Menu...',
                }
            ),
        }

    def clean_phone_number_id(self):
        return (self.cleaned_data.get('phone_number_id') or '').strip() or None

    def clean_access_token(self):
        new_token = (self.cleaned_data.get('access_token') or '').strip()
        if not new_token and self.instance and self.instance.pk:
            return self.instance.access_token
        return new_token

