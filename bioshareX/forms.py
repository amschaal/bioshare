import os

from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm, PasswordResetForm
from django.contrib.auth.models import Group, User
from django.utils.translation import gettext_lazy as _

from bioshareX.models import EmailFooter, FilePath, GroupProfile, Share, SSHKey
from bioshareX.utils import check_symlinks_dfs, paths_contain, search_illegal_symlinks, test_path

# Share names are display-only (never a path, header or filename) and are
# escaped wherever they're rendered, so allow any printable character. Reject
# control characters (including newlines and tabs) and, as a precaution against
# a future unescaped render, < and >.
SHARE_NAME_REGEX = r'^[^\x00-\x1f\x7f<>]+$'
SHARE_NAME_ERRORS = {'invalid': "Share names can't contain < or >, line breaks, or control characters."}
# Mirrors Share.name; declaring the field here drops the model's own limit.
SHARE_NAME_MAX_LENGTH = 125
# The name fields pass strip=True explicitly: RegexField, unlike CharField,
# defaults to strip=False, which would let an all-spaces name through.


class ShareForm(forms.ModelForm):
    name = forms.RegexField(regex=SHARE_NAME_REGEX, max_length=SHARE_NAME_MAX_LENGTH, strip=True, error_messages=SHARE_NAME_ERRORS)
    notes = forms.RegexField(regex=r'^[\w\d\s\'"\.!\?\-@:\(\),;\\\/]+$',label='Description',error_messages={'invalid':'Please avoid special characters'},widget=forms.Textarea(attrs={'rows':5,'cols':80}),required=False)
    tags = forms.RegexField(regex=r'^[\w\d\s,]+$',required=False,error_messages={'invalid':'Only use comma delimited alphanumeric tags'},widget=forms.Textarea(attrs={'rows':3,'cols':80,'placeholder':"seperate tags by commas, eg: important, chimpanzee"}))
    def __init__(self, user, *args, **kwargs):
        require_filesystem = kwargs.pop('require_filesystem', True)
        super(ShareForm, self).__init__(*args, **kwargs)
        from crispy_forms.helper import FormHelper
        self.helper = FormHelper()
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.form_class = 'form-horizontal'
        self.helper.label_class = 'col-sm-3'
        self.helper.field_class = 'col-sm-9'
        if user.is_authenticated:
            self.file_paths = FilePath.objects.all() if user.is_superuser else user.file_paths.all()
        else:
            self.file_paths = []
        self.fields['filesystem'].queryset = user.filesystems
        self.fields['filesystem'].required = require_filesystem
        self.fields['owner'].required = False
        self.fields['owner'].widget.attrs.setdefault('class', 'form-control')
        if not self.initial.get('filesystem'):
            self.initial['filesystem'] = self.get_default_filesystem()
        if not user.is_superuser:
            self.fields.pop('owner',None)
        if not user.can_link:
            self.fields.pop('link_to_path',None)
        else:
            self.fields['link_to_path'].help_text = 'Path must start with one of the following: ' + ', '.join(['"'+fp.path+'"' for fp in self.file_paths])
        self.the_instance = kwargs.get('instance',None)
        if self.the_instance:
            if not self.the_instance.link_to_path:
                self.fields.pop('link_to_path',None)
            if self.the_instance.parent:
                self.fields.pop('filesystem',None)
                self.fields.pop('link_to_path',None)
                self.fields.pop('read_only',None)
        if user.is_superuser:
            footer_qs = EmailFooter.objects.all()
        elif user.is_authenticated:
            footer_qs = EmailFooter.objects.filter(group__in=user.groups.all())
        else:
            footer_qs = EmailFooter.objects.none()
        if self.the_instance and self.the_instance.email_footer_id:
            # On edit, keep the current selection valid even if the editor is
            # not in that footer's group, so saving doesn't clear it.
            footer_qs = (footer_qs | EmailFooter.objects.filter(pk=self.the_instance.email_footer_id)).distinct()
        if footer_qs.exists():
            self.fields['email_footer'].queryset = footer_qs
            self.fields['email_footer'].empty_label = 'Standard footer'
            if not self.the_instance and not self.initial.get('email_footer'):
                default_footer = footer_qs.filter(is_default=True).order_by('group__name').first()
                if default_footer:
                    self.initial['email_footer'] = default_footer
        else:
            self.fields.pop('email_footer', None)
    def clean_link_to_path(self):
        path = self.cleaned_data['link_to_path']
        file_paths = [fp.path for fp in self.file_paths]
        if path == '' or not path:
            path = None
        if path:
            try:
                test_path(path,allow_absolute=True)
            except:
                raise forms.ValidationError('Bad path: "%s"'%path)
            parent_path = paths_contain(file_paths,path,get_path=True)
            if not parent_path:
                raise forms.ValidationError('Path not allowed.')#  Path must start with one of the following: ' + ', '.join(['"'+fp.path+'"' for fp in self.file_paths]))
            else: #Check against regeexes
                self.fp = FilePath.objects.get(path=parent_path)
                if not self.fp.is_valid(path):
                    raise forms.ValidationError('Path not allowed.  Must match begin with {} and match one of the expressions: {}'.format(self.fp.path,', '.join(['"'+r+'"' for r in self.fp.regexes])))
            if not paths_contain(settings.LINK_TO_DIRECTORIES,path):
                raise forms.ValidationError('Path not whitelisted.  Contact the site admin if you believe this to be an error.')
            if not os.path.isdir(path):
                raise forms.ValidationError('Path: Directory "%s" does not exist'%path)
        if self.the_instance:
            if self.the_instance.link_to_path and not path:
                raise forms.ValidationError('It is not possible to change a linked share to a regular share.')
            if not self.the_instance.link_to_path and path:
                raise forms.ValidationError('It is not possible to change a regular share to a linked share.')
        return path
    def clean_slug(self):
        slug = self.cleaned_data.get('slug',None)
        if slug:
            share = Share.objects.filter(slug=slug).first()
            if share and self.instance and share.id != self.instance.id:
                self.add_error('slug', forms.ValidationError('This URL already exists.  Please try another.'))
        return slug
    def clean_filesystem(self):
        filesystem = self.cleaned_data.get('filesystem',None)
        if not filesystem:
            filesystem = self.get_default_filesystem()
        if not filesystem:
            self.add_error('filesystem', forms.ValidationError('Filesystem field is required.'))
        return filesystem
    def get_default_filesystem(self):
        if self.fields['filesystem'].queryset.count() == 1:
            return self.fields['filesystem'].queryset.first()
        elif getattr(settings, 'DEFAULT_FILESYSTEM_ID', None):
            return self.fields['filesystem'].queryset.filter(id=getattr(settings, 'DEFAULT_FILESYSTEM_ID')).first()
    def clean(self):
        cleaned_data = super(ShareForm, self).clean()
        if self.the_instance:
            if self.the_instance.parent:
                return cleaned_data
        path = cleaned_data.get('link_to_path',None)
        if path and not cleaned_data.get('read_only',None):
            self.add_error('read_only', forms.ValidationError('Linked shares must be read only.'))
        cleaned_data['read_only'] = True if path else self.cleaned_data['read_only']
        return cleaned_data
    def save(self, commit=False):
        share = super(ShareForm, self).save(commit=False)
        if hasattr(self,'fp'):
            share.filepath = self.fp
        if commit:
            share.save()
        return share
    class Meta:
        model = Share
        fields = ('name','owner','slug', 'notes','filesystem','link_to_path','read_only','email_footer')
        labels = {'slug':'Friendly URL','notes':'Description','email_footer':'Email footer'}
        help_texts = {'slug':'Optionally enter a string to be used in the URL instead of the randomly generated ID.','owner':'Optionally specify a different owner.','email_footer':'Sign-off appended to share notification emails.'}

class SubShareForm(forms.ModelForm):
    name = forms.RegexField(regex=SHARE_NAME_REGEX, max_length=SHARE_NAME_MAX_LENGTH, strip=True, error_messages=SHARE_NAME_ERRORS)
    notes = forms.RegexField(regex=r'^[\w\d\s\'"\.!\?\-@:,\/]+$',label='Description',error_messages={'invalid':'Please avoid special characters'},widget=forms.Textarea(attrs={'rows':5,'cols':80}),required=False)
    def __init__(self, *args, **kwargs):
        super(SubShareForm, self).__init__(*args, **kwargs)
        from crispy_forms.helper import FormHelper
        self.helper = FormHelper()
        # The template supplies the <form> tag and csrf token; rendering our own
        # would nest forms and detach the template's submit button.
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.form_class = 'form-horizontal'
        self.helper.label_class = 'col-sm-3'
        self.helper.field_class = 'col-sm-9'
    class Meta:
        model = Share
        fields = ('name', 'notes')
        labels = {'notes':'Description'}
class MetaDataForm(forms.Form):
    notes = forms.RegexField(regex=r'^[\w\d\s\'"\.!\?\-@]+$',required=False,error_messages={'invalid':'Please avoid special characters'},widget=forms.Textarea(attrs={'rows':5,'cols':80}))
    tags = forms.RegexField(regex=r'^[\w\d\s,]+$',required=False,error_messages={'invalid':'Only use comma delimited alphanumeric tags'},widget=forms.Textarea(attrs={'rows':3,'cols':80,'placeholder':"seperate tags by commas, eg: important, chimpanzee"}))
#     def clean(self):
#         cleaned_data = super(MetaDataForm, self).clean()
# #         cleaned_data['tags'] = [tag.strip() for tag in cleaned_data['tags'].split(',')]
#         return cleaned_data

class SSHKeyForm(forms.Form):
    name = forms.CharField(max_length=50)
    # Field name kept as rsa_key for the existing view/template/POST contract,
    # but the label no longer is: ed25519 and ecdsa keys are accepted now too.
    rsa_key = forms.FileField(
        label='Public key file',
        help_text='Your .pub file. RSA, Ed25519 and ECDSA keys are accepted.')
    # A public key line is a few hundred bytes; anything larger is not one, and
    # reading it into memory to parse would be pointless work.
    MAX_KEY_BYTES = 16384

    def clean_rsa_key(self):
        import subprocess
        file = self.cleaned_data['rsa_key']
        if not file:
            raise forms.ValidationError("SSH public key required")
        if file.size > self.MAX_KEY_BYTES:
            raise forms.ValidationError("That file is too large to be an SSH public key.")
        # ssh-keygen -l rejects malformed and non-key files outright; exit codes
        # other than 1 (e.g. 255) also mean failure, so test against 0. Its
        # output is discarded: on success it prints the fingerprint and on
        # failure a diagnostic, and both would otherwise land in the server log
        # (or the test runner's output) on every upload. Only the status matters.
        return_code = subprocess.call(['ssh-keygen','-l','-f',file.temporary_file_path()],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      timeout=settings.SUBPROCESS_TIMEOUT)
        if return_code != 0:
            raise forms.ValidationError("Not a valid SSH public key!")
        try:
            contents = file.read().decode('utf-8')
        except UnicodeDecodeError:
            raise forms.ValidationError("Not a valid SSH public key!")
        try:
            key_type, body = SSHKey.parse_key(contents)
        except ValueError as e:
            raise forms.ValidationError(str(e))
        if SSHKey.with_body(body):
            raise forms.ValidationError("This key is already in use.")

        # Store what was validated and nothing else. The raw upload could carry
        # a comment or stray whitespace, and every reader of SSHKey.key would
        # then have to re-derive these two fields from text nobody checked.
        return '%s %s' % (key_type, body)

class UploadFileForm(forms.Form):
    title = forms.CharField(max_length=100)
    file  = forms.FileField()

class FolderForm(forms.Form):
    name = forms.RegexField(regex=r'^[\w\d\ \-_]+$',error_messages={'invalid':'Illegal character in folder name'})
    def clean_name(self):
        name = self.cleaned_data['name']
        return name.strip()
    
class RenameForm(forms.Form):
    from_name = forms.RegexField(regex=r'^[^/]+$',error_messages={'invalid':'Only letters, numbers, and spaces are allowed'},widget=forms.HiddenInput())
    to_name = forms.RegexField(regex=r'^[\w\d\ \-_\.]+$',error_messages={'invalid':'Only letters, numbers, periods, and spaces are allowed'})
    def clean_to_name(self):
        to_name = self.cleaned_data['to_name']
        return to_name.strip()

class SymlinkForm(forms.Form):
    def __init__(self, user, share, subdir=None, *args, **kwargs):
        if user.is_authenticated:
            self.file_paths = FilePath.objects.all() if user.is_superuser else user.file_paths.all()
        else:
            self.file_paths = []
        self.directories_created = []
        self.share = share
        self.subdir = subdir
        self.user = user
        super(SymlinkForm, self).__init__(*args, **kwargs)
    name = forms.RegexField(regex=r'^[\w\d\ \-_\/]+$',error_messages={'invalid':'Illegal character in folder name'})
    target = forms.CharField()
    def clean_target(self):
        path = self.cleaned_data['target']
        file_paths = [fp.path for fp in self.file_paths]
        if not self.user.can_link:
            raise forms.ValidationError('User is not allowed to symlink')
        if path == '' or not path:
            path = None
        if path:
            try:
                test_path(path, allow_absolute=True)
            except:
                raise forms.ValidationError('Bad path: "%s"'%path)
            parent_path = paths_contain(file_paths,path,get_path=True)
            if not parent_path:
                raise forms.ValidationError('Path not allowed.')#  Path must start with one of the following: ' + ', '.join(['"'+fp.path+'"' for fp in self.file_paths]))
            else: #Check against regeexes
                self.fp = FilePath.objects.get(path=parent_path)
                if not self.fp.is_valid(path):
                    raise forms.ValidationError('Path not allowed.  Must match begin with {} and match one of the expressions: {}'.format(self.fp.path,', '.join(['"'+r+'"' for r in self.fp.regexes])))
            if not paths_contain(settings.LINK_TO_DIRECTORIES,path):
                raise forms.ValidationError('Path not whitelisted.  Contact the site admin if you believe this to be an error.')
            if not os.path.isdir(path):
                raise forms.ValidationError('Path: Directory "%s" does not exist'%path)
            try:
                check_symlinks_dfs(path)# search_illegal_symlinks(path) #recursively check for illegal paths
            except Exception as e:
                raise forms.ValidationError(str(e))
        return path
    def clean_name(self):
        name = self.cleaned_data['name']
        if os.path.isabs(name):
            raise forms.ValidationError('Illegal absolute path given for link.')
        if self.subdir:
            self.base_directory = os.path.join(self.share.get_path(), self.subdir)
        else:
            self.base_directory = self.share.get_path()
        self.link_path = os.path.join(self.base_directory, name)
        base_path, link_name = os.path.split(self.link_path)
        # Make sure that everything leading up to the link is a regular old directory.  If it doesn't exist, one will be made.
        while base_path:
            if os.path.exists(base_path) and (not os.path.isdir(base_path) or os.path.islink(base_path)):
                raise forms.ValidationError('The path at {} exists and is not a regular directory.  Symlinks are only allowed in regular directories.'.format(base_path))
            new_path, end = os.path.split(base_path)
            if new_path == base_path:
                break
            base_path = new_path
        if os.path.exists(self.link_path):
            raise forms.ValidationError('The path for "{}" already exists'.format(name))
        return name
    def create_subdirectories(self):
        name = self.cleaned_data['name']
        base_path, name = os.path.split(name)
        if base_path:
            normalized_path = os.path.normpath(base_path)
            path_components = normalized_path.split(os.sep)
            for i in range(len(path_components)):
                subpath = os.sep.join(path_components[:i + 1])
                full_path = os.path.join(self.base_directory, subpath)
                if not os.path.isdir(full_path) and not os.path.exists(base_path):
                    os.mkdir(full_path)
                    self.directories_created.append(subpath)
    def create_link(self):
        self.create_subdirectories()
        # base_path, name = os.path.split(self.link_path)
        # name = self.cleaned_data['name']
        # if not os.path.isdir(base_path) and not os.path.exists(base_path):
        #     os.makedirs(base_path)
        #     self.directories_created = True
        os.symlink(self.cleaned_data['target'], self.link_path)
        return self.link_path


class RegistrationForm(forms.Form):
    """
    Form for registering a new user account.
    
    Validates that the requested username is not already in use, and
    requires the password to be entered twice to catch typos.
    
    Subclasses should feel free to add any additional validation they
    need, but should avoid defining a ``save()`` method -- the actual
    saving of collected user data is delegated to the active
    registration backend.

    """
    required_css_class = 'required'
#     username = forms.RegexField(regex=r'^[\w.@+-]+$',
#                                 max_length=30,
#                                 label=_("Username"),
#                                 error_messages={'invalid': _("This value may contain only letters, numbers and @/./+/-/_ characters.")})
    email = forms.EmailField(label=_("E-mail"))
    password1 = forms.CharField(widget=forms.PasswordInput,
                                label=_("Password"))
    password2 = forms.CharField(widget=forms.PasswordInput,
                                label=_("Password (again)"))
    
#     def clean_username(self):
#         """
#         Validate that the username is alphanumeric and is not already
#         in use.
#         
#         """
#         existing = User.objects.filter(username__iexact=self.cleaned_data['username'])
#         if existing.exists():
#             raise forms.ValidationError(_("A user with that username already exists."))
#         else:
#             return self.cleaned_data['username']

    def clean(self):
        """
        Verifiy that the values entered into the two password fields
        match. Note that an error here will end up in
        ``non_field_errors()`` because it doesn't apply to a single
        field.
        
        """
        if 'email' in self.cleaned_data:
            self.cleaned_data['username']=self.cleaned_data['email']
        if 'password1' in self.cleaned_data and 'password2' in self.cleaned_data:
            if self.cleaned_data['password1'] != self.cleaned_data['password2']:
                raise forms.ValidationError(_("The two password fields didn't match."))
        return self.cleaned_data
    def clean_email(self):
        """
        Validate that the supplied email address is unique for the
        site.
        
        """
        if User.objects.filter(email__iexact=self.cleaned_data['email']):
            raise forms.ValidationError(_("This email address is already in use. Please supply a different email address."))
        return self.cleaned_data['email']

from django.template.loader import render_to_string


def json_form_validate(form,save=False,html=True,template='ajax/crispy_form.html'):
    data={}
    if form.is_valid():
        data['status']='success'
        if save:
            try:
                data['objects']=[form.save()]
            except:
                pass
    else:
        data['status']='error'
        data['errors']=dict((key, value) for (key, value) in form.errors.items())
        data['html']= render_to_string(template,{'form':form})
    return data


from django.contrib import auth


class PasswordChangeForm(auth.forms.PasswordChangeForm):
    MIN_LENGTH = 8

    def clean_new_password1(self):
        password1 = self.cleaned_data.get('new_password1')

        # At least MIN_LENGTH long
        if len(password1) < self.MIN_LENGTH:
            raise forms.ValidationError("The new password must be at least %d characters long." % self.MIN_LENGTH)

        # At least one letter and one non-letter
#         first_isalpha = password1[0].isalpha()
#         if all(c.isalpha() == first_isalpha for c in password1):
#             raise forms.ValidationError("The new password must contain at least one letter and at least one digit or" \
#                                         " punctuation character.")

        # ... any other validation you want ...

        return password1

class SetPasswordForm(auth.forms.SetPasswordForm):
    MIN_LENGTH = 8

    def clean_new_password1(self):
        password1 = self.cleaned_data.get('new_password1')

        # At least MIN_LENGTH long
        if len(password1) < self.MIN_LENGTH:
            raise forms.ValidationError("The new password must be at least %d characters long." % self.MIN_LENGTH)

        # At least one letter and one non-letter
#         first_isalpha = password1[0].isalpha()
#         if all(c.isalpha() == first_isalpha for c in password1):
#             raise forms.ValidationError("The new password must contain at least one letter and at least one digit or" \
#                                         " punctuation character.")

        # ... any other validation you want ...

        return password1

class BiosharePasswordResetForm(PasswordResetForm):
        def save(self, *args,**kwargs):
            """
            Generates a one-use only link for resetting password and sends to the
            user.
            """
            email = self.cleaned_data["email"]
            if User.objects.filter(email=email.lower()).count() == 0:
                self.send_mail(subject_template_name='registration/bad_password_reset_email_subject.txt', email_template_name='registration/bad_password_reset_email_body.txt',
                               context={'email':email}, from_email=settings.DEFAULT_FROM_EMAIL, to_email=email)
            else:
                super(BiosharePasswordResetForm, self).save(*args,**kwargs)

class BioshareAuthenticationForm(AuthenticationForm):
    def clean_username(self):
        return self.cleaned_data.get('username').lower()

class GroupForm(forms.ModelForm):
    class Meta:
        model = Group
        fields = ('name',)

class GroupProfileForm(forms.ModelForm):
    def save(self,group,user,commit=True,**kwargs):
        instance = super(GroupProfileForm, self).save(commit=False,**kwargs)
        instance.group = group
        if not hasattr(instance, 'created_by'):
            instance.created_by = user
        if commit:
            instance.save()
    class Meta:
        model = GroupProfile
        fields = ('description',)

class ShareReadOnlyForm(forms.Form):
    email = forms.EmailField()